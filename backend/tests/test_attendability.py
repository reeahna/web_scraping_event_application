"""Leaving out what is not an event a person can go to."""

import json

import httpx
import pytest

from app.config import get_settings
from app.models.event import Event
from app.models.extraction_run import ExtractionRun
from app.repositories.event import decode_stored_html_entities
from app.schemas.extraction import SiteConfiguration
from app.services.attendability import (
    AUDIENCE,
    CANCELLED,
    CERTIFICATION,
    CONFERENCE,
    DEADLINE,
    INTERNAL,
    PROFESSIONAL,
    VIRTUAL,
    hide_unattendable_events,
    not_attendable_reason,
)
from app.services.extraction_runs import preview_extraction, run_extraction
from app.services.fingerprints import title_key
from app.services.website_configuration import approve_configuration
from tests.extraction_helpers import html_handler, patched_http_fetch


@pytest.mark.parametrize(
    "title,reason",
    [
        ("Virtual Book Club", VIRTUAL),
        ("Intro to Grant Writing (Webinar)", VIRTUAL),
        ("Key Job Search Strategies: Insights for Bioscientists (webinars)", VIRTUAL),
        ("Online Info Session: MBA Program", VIRTUAL),
        ("Livestream: Chancellor's Address", VIRTUAL),
        ("PMP Certification Training in Bloomington, IN", CERTIFICATION),
        ("Lean Six Sigma Green Belt 4-Day Classroom", CERTIFICATION),
        ("TRAINING | SB 2030: Buildings, Energy and Environment (4 AIA LU/HSW)", CERTIFICATION),
        ("ServSafe Certificate Course", CERTIFICATION),
        ("2026 Midwest Higher Education Conference", CONFERENCE),
        ("Symposium on Rural Health", CONFERENCE),
        (
            "10th International Workshop on Materials Analysis and Processing in Magnetic Fields",
            CONFERENCE,
        ),
        ("Women in Tech Leadership Summit", CONFERENCE),
        ("Last Day to Drop a Class", DEADLINE),
        ("Registration Closes for Spring Intramurals", DEADLINE),
        ("Scholarship Application Deadline", DEADLINE),
        ("Fall Break", DEADLINE),
        ("Thanksgiving Recess Begins", DEADLINE),
        ("Final Exams", DEADLINE),
        ("Classes Begin", DEADLINE),
        ("Grades Due", DEADLINE),
        ("Reminder: Parking Permits Expire", DEADLINE),
        ("Biology Department Faculty Meeting", INTERNAL),
        ("Dissertation Defense: Jane Doe", INTERNAL),
        ("Staff Training: New Expense System", INTERNAL),
        ("Office Hours with the Dean", INTERNAL),
        # Titles seen on the Bloomington and Bethlehem sources.
        ("CANCELED: Full Frontal Comedy Show", CANCELLED),
        ("Rethinking Peer Review *CANCELED*", CANCELLED),
        ("• RESCHEDULED TO MARCH 27, 2027 • Stephen Wade, Banjo Player", CANCELLED),
        ("• DEC. 6 Open Mike Night IS CANCELED DUE TO A SEPARATE EVENT. Thank You!", CANCELLED),
        ("Jazz Night (Cancelled)", CANCELLED),
        ("Pennsylvania Latino Convention 2026", CONFERENCE),
        ("Attendee Registration Indiana Society of Physician Recruiters (INSPR) 2026", CONFERENCE),
        ("Stark Seminar Series: Junfang Wu, PhD", CONFERENCE),
        ("Zachary Celentano - BMB Seminar", CONFERENCE),
        ("December Real Estate Masterclass | Roots Realty Co.", PROFESSIONAL),
        ("How To Deal with Difficult Employees for Business Owners, Entrepreneurs, HR",
         PROFESSIONAL),
        ("Integrating Somatic Awareness and Expressive Arts in Clinical Practice", PROFESSIONAL),
        ("Bloomington, Indiana: Empower Your Finances", PROFESSIONAL),
        ("Road to Financial Wellness: Investing for Beginners", PROFESSIONAL),
        ("Medicare 101 Educational Event", PROFESSIONAL),
        ("How to Start a Small Mobile Food Business", PROFESSIONAL),
        ("Grow Your Residual Income!", PROFESSIONAL),
        ("Holiday Connections: Building Business Relationships.", PROFESSIONAL),
        ("Job Seekers: Holiday Networking Social", PROFESSIONAL),
        ("Digit Amputations and Replantation", PROFESSIONAL),
        ("Distal Humerus Fractures + Cases", PROFESSIONAL),
        ("Toddler Storytime", AUDIENCE),
        ("Smith 2 & Ed 3: Lucky Charms", AUDIENCE),
        ("Movie Night for Cravens Floor 1", AUDIENCE),
        ("NC Class of 2016 Reunion", AUDIENCE),
        ("Lehigh County Senior Expo", AUDIENCE),
        ("Indianapolis Speed Dating for Singles Age 38-54", AUDIENCE),
        ("Holiday Ceramic Ornaments (Family Workshop, Ages 6-10) Session A", AUDIENCE),
        ("Teen Art Club Ages 12 to 17", AUDIENCE),
        ("IUAA Metro NYC Game Watch: IU Football vs North Texas", AUDIENCE),
        ("SWK-S 502 0001 7611 4268", INTERNAL),
        ("ANAT-D502, Rm IB 317, 12PM-4PM", INTERNAL),
        ("BUS X100 Mentoring Sessions - Lee", INTERNAL),
        ("IUH-Rehab Svc Mtg/Chris Gales/ce", INTERNAL),
        ("6 Lane Reservation", INTERNAL),
        ("812 Consulting Final Round Interviews - Day 1", INTERNAL),
        ("MS1 Exam proctoring", INTERNAL),
        ("Private Meetings", INTERNAL),
        ("Meeting", INTERNAL),
        ("Spring 2027: Winter Session Break (for Winter classes).", DEADLINE),
        ("Spring 2027: 50% Refund deadline for 13-Week classes", DEADLINE),
        ("50% Refund Period Ends for first eight weeks session", DEADLINE),
        ("Spring 2027: eDrop/eAdd Schedule Adjustment and Initial Registration", DEADLINE),
        ("School Closed", DEADLINE),
        ("IUH-Years of Service Awards/Lori Kern/ce", INTERNAL),
        ("Years of Service Awards", INTERNAL),
        ("SPINE: OITE Review", INTERNAL),
        ("Embedded Accessible Educational Services (AES)", INTERNAL),
        ("Drop-In Career Coaching", INTERNAL),
        ("Learning Lab", INTERNAL),
        ("Study", INTERNAL),
        ("FOLK 100: Foundations of our Fields", INTERNAL),
        ("Wellness Week", DEADLINE),
        ("Learn How to Apply for the 2027 Rural Placemaking Studio", INTERNAL),
        ("Senior U: Intro to Email and Internet", AUDIENCE),
        ("VITAL Volunteer Orientation Session - Teaching English as a New Language", INTERNAL),
        ("Corvalan Collab_Individual Clients", INTERNAL),
        ("Elston Group Meeting - First Years", INTERNAL),
        ("Internal Medicine Residency Didactics", INTERNAL),
        ("Studying", INTERNAL),
        ("Mysticism Reading Group", INTERNAL),
        ("Dame’s meeting", INTERNAL),
        ("CCBB Seminar Guest Speaker: Dr. Tianyi Mao 10/9/26", INTERNAL),
        # A course's own class meetings.
        ("Monday Lecture", INTERNAL),
        ("Monday Lessons", INTERNAL),
        ("Thursday Class", INTERNAL),
        ("Lecture", INTERNAL),
        ("Lecture 5", INTERNAL),
        ("Class Lecture - Week 3", INTERNAL),
        ("Week 3 Lecture: Enzyme Kinetics", INTERNAL),
        ("Biology 1010 Lecture", INTERNAL),
        ("Recitation", INTERNAL),
        ("Discussion Section 2", INTERNAL),
        ("Class Session: Intro to Statistics", INTERNAL),
        # Seen on the live site in the first daily review.
        ("Executive Board Meeting", INTERNAL),
        ("GPSG Cabinet Meetings", INTERNAL),
        ("WAC Weekly Leadership Meeting", INTERNAL),
        ("Meeting #2", INTERNAL),
        ("GSSO Escape Room Setup", INTERNAL),
        ("Kill Roy: Volume 10 Pre-Event Meeting", INTERNAL),
        ("Instructor Luncheon (Closed)", INTERNAL),
        ("LIVEWHALE TEST EVENT", INTERNAL),
        ("ICMH Journal Club", INTERNAL),
        ("BMBP Presents Faculty Candidate David L. Mobley", INTERNAL),
        ("Introduction to Limited Submissions", INTERNAL),
        ("Faculty and Staff Flu Shot Clinics", INTERNAL),
        ("Experiential Learning Series: Creating a Community-Engaged Course Syllabus", INTERNAL),
        ("Simplifying Complex Concepts in the Classroom", INTERNAL),
        ("eShipGlobal System Training", INTERNAL),
        ("Help Center Training Weekend", INTERNAL),
        ("IU Football Parking - October 17 vs. Ohio State", INTERNAL),
        ("Move your Car by 6 p.m. - Ohio State vs IU", INTERNAL),
        ("Trellis Student Financial Wellness Survey", INTERNAL),
        ("IUSON - H356 Group 1", INTERNAL),
        ("IUSM - FCP1 small groups", INTERNAL),
        ("Tanner H399 Honors", INTERNAL),
        ("Motor Speech Study Session", INTERNAL),
        ("Izzy study seshhhh", INTERNAL),
        ("Anatomy Review, Exam 2", INTERNAL),
        ("Discussion 10/20", INTERNAL),
        ("Stellic Drop-ins", INTERNAL),
        ("Chill/Study Night", INTERNAL),
        ("AI Innovation Hub Open Office (in-person, IU Bloomington)", INTERNAL),
        ("Team Captain Meeting", INTERNAL),
        ("New Faculty Teaching Conversations: Share an Idea, Leave with Many", INTERNAL),
        ("Teaching for a Multilingual Campus: Practical Strategies for Access", INTERNAL),
        ("Improving Reading Comprehension: Why Students Struggle & What You Can Do",
         INTERNAL),
        ("Scholarly Writing Program Fall Retreat", INTERNAL),
        ("Senior Planet: AI & Disinformation", AUDIENCE),
        ("College Alumni Awards Celebration", AUDIENCE),
        ("Cheri Goodall - Chemical Biology Supergroup", INTERNAL),
        ("Prospective Doctoral Student Open House", AUDIENCE),
        ("Academy of Teaching Scholars: Best Practices in Global Health Education", INTERNAL),
        ("Care Support Community of Practice: Health Literacy", INTERNAL),
        ("Study group (A,K,H)", INTERNAL),
        ("Study hall event", INTERNAL),
        ("Study w/ the SIAs", INTERNAL),
        ("PHA Recruitment Chairs Meeting", INTERNAL),
        ("Communities of Practice Treasurers' Meeting", INTERNAL),
        ("Kelley Full-Time +Flex MBA Campus Visit", AUDIENCE),
        ("Family Art Lab", AUDIENCE),
        ("Creative Family Workshop: Quilt Collages", AUDIENCE),
        ("Family Series: Pete the Cat", AUDIENCE),
        ("Meeting the Needs of Neurodiverse Students", INTERNAL),
        ("WeVideo (PlayPosit Basics)", INTERNAL),
        ("WeVideo: Increase Student Engagement with Branched Learning", INTERNAL),
        ("Ally** Making Courses Accessible Demo", INTERNAL),
        ("Setting up Canvas for Student Success: Accessibility and Usability", INTERNAL),
        ("Amplifying Career Competencies Faculty Learning Community Showcase", INTERNAL),
        ("Communities of Practice Event Managers' Meeting", INTERNAL),
        ("Community-Engaged Learning: Critical reflection to deepen student learning",
         INTERNAL),
        ("The Essential Elements of High-Impact Practices: Creating Conditions for Deep "
         "Learning", INTERNAL),
        ("Academic Leadership Series: Current Conversations with OVPFAA", INTERNAL),
        ("LehighLEAN Metrics (NEW!)", INTERNAL),
        ("Curating Curiosity: Integrating IUB Museums into your Course Curriculum", INTERNAL),
        ("Breakfast with Bluey and Bingo", AUDIENCE),
        ("Workshop: Pronunciation Brush-Up for International TAs", INTERNAL),
        ("Developing a Study Abroad Program", INTERNAL),
        ("Baby Time", AUDIENCE),
        ("Baby Playgroups", AUDIENCE),
        ("Kids Chess Club", AUDIENCE),
        ("Little Play Date!", AUDIENCE),
        ("Youth Theater Program Presents ‘Annie KIDS’", AUDIENCE),
        ("Let's Get Moving : Chair-Based Exercise Class", AUDIENCE),
        ("Children’s Drawing from the Masters", AUDIENCE),
        ("Kids Eat Free", AUDIENCE),
        ("Google NotebookLM for Teaching and Learning", INTERNAL),
        ("Babytime", AUDIENCE),
        ("ToddlerTime", AUDIENCE),
        ("Terrific Twos", AUDIENCE),
        ("Family Playtime", AUDIENCE),
        ("MMSD Play & Learn", AUDIENCE),
        ("Kids LEGO® Masters", AUDIENCE),
        ("Tween Manga Club", AUDIENCE),
        ("Get to Know the Guitar: Kids Edition", AUDIENCE),
        ("Wagner College: Children's Learn to Swim (Level 1)", AUDIENCE),
        ("Basketball Clinic at Highbridge Recreation Center (Ages: 5 to 7)", AUDIENCE),
        ("NYC Parks Flag Football Citywide Championship - 10U Coed Division", AUDIENCE),
        ("Dornsife After-School Music Program", AUDIENCE),
        ("Oconee 4-H Jr. Chefs Club Meeting", AUDIENCE),
        ("Zumba Gold®", AUDIENCE),
        ("Dance Movement Therapy For Seniors", AUDIENCE),
        ("Chair Yoga", AUDIENCE),
        ("Drop-in Academic Coaching", INTERNAL),
        ("Study Abroad Walk-In Hours", INTERNAL),
        ("Adult Tutoring", INTERNAL),
        ("Academic Leader Learning Series: Team Design & Effectiveness", INTERNAL),
        ("LARC R3 Facility Basic Orientation-In-Person Training", INTERNAL),
        ("Wake up to donuts on your doorstep from Do-Rite! Order by 10pm Friday.", INTERNAL),
        ("Baby Laptime", AUDIENCE),
        ("Talk With Your Baby", AUDIENCE),
        ("Speed Slow Down: Mama & Baby Flow", AUDIENCE),
        ("Children's International Story Hour", AUDIENCE),
        ("Stay-n-Play @Central Children's Room", AUDIENCE),
        ("TK-5th Playtime@West", AUDIENCE),
        ("Littlest Sewists", AUDIENCE),
        ("Wee-One Wednesdays", AUDIENCE),
        ("Made by Me & My Grown-up", AUDIENCE),
        ("DIY Kids | Yarn Weaving", AUDIENCE),
        ("Unbooked Kids", AUDIENCE),
        ("Ready for Kindergarten Class", AUDIENCE),
        ("After School Snack", AUDIENCE),
        ("Tech Help for Seniors", INTERNAL),
        ("Chair Aerobics", AUDIENCE),
        ("Join the Brown Club of Greater Miami for an Afternoon at the Theater!", AUDIENCE),
        ("Technology Help @Central, (Onsite w/Remote Option)", INTERNAL),
        ("College & Career Drop In", INTERNAL),
        ("Free Legal Clinic", INTERNAL),
        ("Time/Task Management Coaching (one-on-one appointments)", INTERNAL),
        ("Connect with Your Area Coordinator: Kim!", INTERNAL),
        ("Digital Skills for Life - Google Apps", INTERNAL),
        ("ESOL Class", INTERNAL),
        ("WBB VT Practice (Delaware)", INTERNAL),
        ("Fall 2026 QSCC Attendance", INTERNAL),
        ("Library Early Closure", DEADLINE),
        ("Closed \u2013 Main Library", DEADLINE),
        ("Walter Center Closed", DEADLINE),
        ("Close at 5:00 p.m. for Thanksgiving", DEADLINE),
        ("Library closes 5pm-Thanksgiving Day", DEADLINE),
        ("UNIVERSITY HOLIDAY - Thanksgiving Day", DEADLINE),
        ("Thanksgiving Holiday - City Facilities Closed", DEADLINE),
        ("Thanksgiving Day", DEADLINE),
        ("The Mill Coffee and Bistro Thanksgiving Hours", DEADLINE),
        ("DeGowin Blood Center Special Saturday Hours", DEADLINE),
        ("Getting Started with Turnitin", INTERNAL),
        ("Benefits and Resources - Social Work Intern", INTERNAL),
        ("Career Study Halls", INTERNAL),
        ("Teensy Weensy Tales", AUDIENCE),
        ("Family Time", AUDIENCE),
        ("Youth Research Class", AUDIENCE),
        ("Central- Music and Movement", AUDIENCE),
        ("Homework Help", INTERNAL),
        ("Peer Career Advisor Open Hours", INTERNAL),
        ("Research Computing and Data Drop-in Support", INTERNAL),
        ("No-Fee Yard Waste Pickup (east of Abbot Road)", INTERNAL),
        ("Examplify Help Sessions", INTERNAL),
        ("How Students Use Ally", INTERNAL),
        ("Norris Mini Courses Early Registration", DEADLINE),
        ("Donations Accepted For Toy Swap", DEADLINE),
        ("Art for Little Ones", AUDIENCE),
        ("Tiny to Two", AUDIENCE),
        ("Little Makers", AUDIENCE),
        ("Senior Cardio Sculpt", AUDIENCE),
        ("Accelerate: Drop in for resume help (in person)", INTERNAL),
        ("Lease Review Clinic", INTERNAL),
        ("Free HIV & HCV Testing", INTERNAL),
        ("SEES Grad Defense: Maryam Torkashvand - PhD Defense", INTERNAL),
        ("Geophysics Lunch Bunch: AGU Poster & Talk Practice", INTERNAL),
        ("Joint Seminar 237 - Macroeconomics/Monetary Economics", INTERNAL),
        ("BPM 102 People Management in a Union Environment", INTERNAL),
        ("Lead@State: Strategic Planning & Organizational Change", INTERNAL),
        ("Badger Volunteers Elevate Team Leader Registration", DEADLINE),
        ("1st and 2nd Grade Book Club", AUDIENCE),
        ("Little Builders: Books and Block Play", AUDIENCE),
        ("Youth Chess Club", AUDIENCE),
        ("Youth Animation Club (Fall 2026)", AUDIENCE),
        ("Matt Heaton Family Sing-along", AUDIENCE),
        ("Read to a Dog!", AUDIENCE),
        ("Rainbow Elders First Wednesday Breakfast:", AUDIENCE),
        ("CAS Career Drop-ins", INTERNAL),
        ("Drop in with the Dietitian - Leach", INTERNAL),
        ("Drop-In Math Help: Open to All", INTERNAL),
        ("Chemistry Final Exams Tutoring by AXS", INTERNAL),
        ("One-on-One Computer Assistance", INTERNAL),
        ("Digital Skills Hub", INTERNAL),
        ("Grocery Shuttle - Trader Joes & Albertsons", INTERNAL),
        ("WellSpace Drop-In Series: Nurse Is In", INTERNAL),
        ("Connect and Assist with Seattle Public Utilities", INTERNAL),
        ("Defense Announcement - Alp Sahin", INTERNAL),
        ("SFAB (Mandatory) Training", INTERNAL),
        ("Exec Interviews", INTERNAL),
        ("OB-GYN POCUS Practice", INTERNAL),
        ("Time for A,B,C’s & 1,2,3’s", AUDIENCE),
        ("Youth Drop-in Chess", AUDIENCE),
        ("Read to Cats!", AUDIENCE),
        ("Memory Cafe", AUDIENCE),
        ("Free Legal Advice Clinic", INTERNAL),
        ("Graduate Career Fellow Open Hours for PhD Students: Hybrid", INTERNAL),
        ("Mobile Vaccine Clinic", INTERNAL),
        ("Drop-in for ear acupuncture", INTERNAL),
        ("Learn English at the Library (Intermediate)", INTERNAL),
        ("Seller Item Drop-Off: 62nd Annual Hoofer Ski & Snowboard Resale", DEADLINE),
        ("Open for Recreational Play from 11am-5pm", DEADLINE),
        ("Bilingual Baby Bounce (Spanish/Español) @West", AUDIENCE),
        ("Building Little Readers", AUDIENCE),
        ("Discovery Tykes at the Museum of Natural History", AUDIENCE),
        ("Little Beats", AUDIENCE),
        ("Dance for People with Parkinson's", AUDIENCE),
        ("ELL - Conversation Practice at the Library", INTERNAL),
        ("Project READ Tutoring", INTERNAL),
        ("Open Call to Artists: BHS 26th Annual Winter Art Show", DEADLINE),
        ("Defense Announcment - Inayath Nelliyali", INTERNAL),
        ("Officer Check In - Indianapolis", INTERNAL),
        ("MCBGP first-year rotation reports", INTERNAL),
        ("Faculty Entrepreneur Connect: University Participation in SBIR/STTR", INTERNAL),
        ("Your Teaching, Your Evidence, Your SoTL Story", INTERNAL),
        ("Teaching Book Club Fall 2026", INTERNAL),
        ("Stanley Creates | Children’s Holiday Apron", AUDIENCE),
        ("Little Sparks", AUDIENCE),
        ("Eik the Read Dog", AUDIENCE),
        ("Community Toy Swap Kids Zone", AUDIENCE),
        ("Breakfast with Santa", AUDIENCE),
        ("Sensory-Friendly Photos with Santa", AUDIENCE),
        ("Math Tutoring with New Haven Math Partners", INTERNAL),
        ("Tutoring session", INTERNAL),
        ("Resume, Job Application, and Tech Support", INTERNAL),
        ("Business Recycling Drive-Thru", INTERNAL),
        ("[Full] Dungeons & Dragons: Fairy Court Quest", DEADLINE),
        ("Girl Scout Troop 3780", AUDIENCE),
        ("December Arts & Crafts Fun with Brown Alumni in Palo Alto", AUDIENCE),
        ("Community Notary Day", INTERNAL),
        ("Drop-in Support at Let's Talk", INTERNAL),
        ("Junior Readers Book Club", AUDIENCE),
        ("Sequoya Kids' Chess Club", AUDIENCE),
        ("Messy Sensory Play", AUDIENCE),
        ("Dementia Program: Journeys & Stories: A Passport to Memory", AUDIENCE),
        ("Midlife Women's Wellness Collective: Advocating for Your Health", AUDIENCE),
        ("Food For Lane County's Mobile Pantry", INTERNAL),
        ("WCAS Reading Period begins", DEADLINE),
        ("Reading/Review/Recitation Week", DEADLINE),
        ("Reading with Rover", AUDIENCE),
        ("Letters To Santa", AUDIENCE),
        ("Get to Know Brown Pre-College 2027", AUDIENCE),
        ("Young Brunonians in London: A Festive Gathering", AUDIENCE),
        ("M.S. in Business Analytics Application Strategy Session", AUDIENCE),
        ("Nutritious U Food Pantry (West Bank Skyway)", INTERNAL),
        ("West Bank Skyway December 8 Clothing Closet", INTERNAL),
        ("Pop-up Counselor: Dr. Dylan Harrell", INTERNAL),
        ("Tour Full – Sea Turtle Hospital", DEADLINE),
        ("Dean of the College of Engineering Finalist Open Forum", INTERNAL),
        ("IRIM Executive Director Search Vision Talk: Candidate 1", INTERNAL),
        ("Using Technology to Increase Student Engagement", INTERNAL),
        ("Afterschool LEGO Club", AUDIENCE),
        ("Play, Learn, Create @Claremont", AUDIENCE),
        ("Benefits Lawyer in the Library @Central", INTERNAL),
        ("Career Advice with MassHire", INTERNAL),
        ("Health Careers Advising | FlexMed Drop-Ins", INTERNAL),
        ("ISS Study Week + Express Travel Signatures", INTERNAL),
        ("Women\u2019s Week 2027 Call for Proposals", DEADLINE),
        ("Register for OFA Dance Community Courses", DEADLINE),
        ("Spring 2027 Involvement Fair [Tuesday Sign-Ups]", DEADLINE),
        ("Apply to West House", DEADLINE),
        ("Rotaract Club Membership Application \u2013 Open Year-Round", DEADLINE),
        ("Thanksgiving To Go Order Pick Up", DEADLINE),
        ("Baby Gym", AUDIENCE),
        ("Movement for Oldish Folks", AUDIENCE),
        ("Read on the Rug", AUDIENCE),
        ("Advisor Drop In - Indianapolis", INTERNAL),
        ("Tech Time Drop-In", INTERNAL),
        ("One-on-one Career Services Help", INTERNAL),
        ("Habitat Homeowner Program Informational Meeting", INTERNAL),
        ("At-Home Wreathmaking Kit (pick-up)", DEADLINE),
        ("AI in 2026: What Faculty Need to Know", INTERNAL),
        ("Hannukah Faculty Bagel Brunch", INTERNAL),
        ("Thriving After Your 40s", AUDIENCE),
        ("Dream Bus at Creekside Elementary", AUDIENCE),
        ("Madison Writing Assistance at Hawthorne", INTERNAL),
        ("Eviction Defense Center @Central Com", INTERNAL),
        ("ESL Conversation Club @West", INTERNAL),
        ("Call for Participants: Humanities Data Visualization", DEADLINE),
        ("Brown Sugar Bakery is perfect for any occasion! Order by Tuesday.", DEADLINE),
        ("All Aboard the Polar Express! - PROGRAM FULL", DEADLINE),
        ("Holiday Herbal Tea Support Blends @North (RSVP Full)", DEADLINE),
        ("Ph.D. Students and Postdocs: AGU Practice Presentations", INTERNAL),
        ("Dissertation Talk: Toward Physical Audio Scaling", INTERNAL),
        ("Panama Participant Training", INTERNAL),
        ("Simon Music Building elevators out of service: December 7 – January 15", INTERNAL),
        ("Career Mentoring Residency Prep Series: Away Rotations", INTERNAL),
        ("Communications Committee", INTERNAL),
        ("Cook County Clerk - Information Table", INTERNAL),
        ("Spirituality and Religion as We Age", AUDIENCE),
        ("Postpartum Support Group, December 15", AUDIENCE),
        ("Central- Read to a Therapy Cat", AUDIENCE),
        ("Hora de cuentos", AUDIENCE),
        ("Story Starters Welcome & Wonder: Where curiosity and kindness begin", AUDIENCE),
        ("Brown Club of Baltimore Holiday Happy Hour", AUDIENCE),
        ("2027 Brown Club of Boston: Volunteering at Cradles to Crayons", AUDIENCE),
        ("Memory Screening with ADRC (15-minute appointments)", INTERNAL),
        ("College Application Workshop", INTERNAL),
        ("Bilingual Sensation Station / Estación sensorial bilingüe", AUDIENCE),
        ("Fine Motor Fridays", AUDIENCE),
        ("Creative Aging Seated Yoga", AUDIENCE),
        ("Kiwanis Key Club of Bloomington Meeting", AUDIENCE),
        ("Family Fun Night | Read to the Dogs", AUDIENCE),
        ("Set Sail!: A Hands-On Collage Workshop for Youth", AUDIENCE),
        ("VITAL English Language Group - Conversation with Tom B.", INTERNAL),
        ("Community Health Access Program Drop-in", INTERNAL),
        ("Eviction & Housing Legal Clinic", INTERNAL),
        ("BB Practice (Finals)", INTERNAL),
        ("Senior Study @ Maddock", INTERNAL),
        ("WFHB Quarterly Meet-up for station volunteers and staff", INTERNAL),
        ("Bloomington Rotary Club", INTERNAL),
        ("Sensory Crawl, December 16", AUDIENCE),
        ("Movers & Shakers: BABY RAVE", AUDIENCE),
        ("Need Medical Care @Central", INTERNAL),
        ("Veteran Support Services @Central", INTERNAL),
        ("American Job Center tabling @ Ives", INTERNAL),
        ("IDP Luncheon Workshop Series for Postdocs", INTERNAL),
        ("Improving Consent Form Readability for Human Participants", INTERNAL),
        ("Campus Mail 101", INTERNAL),
        ("Sensation Stations", AUDIENCE),
        ("Dance Party - Scarves and Shaker Eggs", AUDIENCE),
        ("Girl Scouts of Central Indiana Meeting - New Members Welcome", AUDIENCE),
        ("Book Chat: Youth Edition", AUDIENCE),
        ("Mini Class with the Little Gym", AUDIENCE),
        ("Baby Builders, December 22", AUDIENCE),
        ("Crafting Hour: Office of Student Life Staff Engagement Committee", INTERNAL),
        ("Canvas New Quizzes", INTERNAL),
        ("Design in 7 Student Illustrator Submission", DEADLINE),
        ("Brown Center for Theoretical Physics & Innovation Seminar featuring Daine Danielson, MIT",
         CONFERENCE),
        ("NYC Parks Celebrates World Basketball Day - Youth Coed Clinic", AUDIENCE),
        ("AAUW Money Smart: Smart Future", PROFESSIONAL),
        ("Call for Vendors: Spring Arts & Crafts Fair!", DEADLINE),
        ("Care Talk - Child care & parenting: Navigating co-parenting", INTERNAL),
        ("2026 LRDC Cross Talk Series: Internal Award Presentation", INTERNAL),
        ("Beyond Compliance: Practical Strategies for Creating Accessible Course Content",
         INTERNAL),
        ("Senior Community Day", AUDIENCE),
        ("TWW Teaching Hunker (Session #4)", INTERNAL),
        ("Kindermusik with Beyond Arts & Music", AUDIENCE),
        ("Central- Sensory Friendly Playtime", AUDIENCE),
        ("School's Off, Movie's On!", AUDIENCE),
        ("Discover the Oregon MBA", INTERNAL),
        ("Tech + Communications: Exploring iSchool & Newhouse Dual Programs", INTERNAL),
        ("Master of Science in Analytics On-Site Small Group Chat", INTERNAL),
        ("God of Carnage Rehearsal (event ID# 472033)", INTERNAL),
        ("God of Carnage Designer Run (event ID# 472600)", INTERNAL),
        ("[CLASS FULL] ELL - Evening Chat", DEADLINE),
        ("Building Hours - RSF", INTERNAL),
        ("EBB Exam Software Drop-In Hour", INTERNAL),
        ("Chemistry Study Day", INTERNAL),
        ("Introduction to IP Review Session: Copyright and Trademarks", INTERNAL),
        ("No Bioengineering Seminar Today", INTERNAL),
        ("No PAWS today - Fall Break", INTERNAL),
        ("Join SOCHI Email List!", INTERNAL),
        ("VB Visiting Team Practice", INTERNAL),
        ("IA BB Practice", INTERNAL),
        ("Staff Garden Volunteer Day", INTERNAL),
        ("PHYSED 3 017 24692 2268", INTERNAL),
        ("CSE Defense: Designing Concurrent Data Structures with Workload, Hardware and "
         "Semantic Awareness", INTERNAL),
        ("CSE Dissertation: Reimagining Shared Memory over One-Sided RDMA", INTERNAL),
        ("NCTA Short Course: Who Owns the Night Sky? Teaching the Contested Landscape",
         PROFESSIONAL),
        ("MC", INTERNAL),
        ("VL", INTERNAL),
        ("Trunk or Treat - Pediatrics SIG", AUDIENCE),
        ("Using VoiceThread to Engage Students*", INTERNAL),
        ("ACBP Student Defense- Connor J. Cunningham", INTERNAL),
        ("How to do Scholarship of Teaching and Learning: Formulating Research Questions",
         INTERNAL),
        ("30-minute Research Refresher: Proposal Budget Basics", INTERNAL),
        ("WeVideo: Student Centered Learning with Learner Made Interactive Video", INTERNAL),
        ("City of Bethlehem’s Annual Trick or Treat Night", AUDIENCE),
        ("BTAA WIT Coffee Catch-up: Cyber Safety/Security Panel", PROFESSIONAL),
        ("2026 Game Watch Football IUAA Nashville IU vs Ohio State", AUDIENCE),
        ("IUAA Colorado: Hoosier Halloween", AUDIENCE),
        ("Teen Winter Skate Night", AUDIENCE),
        ("Tot-Tastic Day Off", AUDIENCE),
        ("Art Hive for 50+", AUDIENCE),
        ("Emeriti House Current Events", AUDIENCE),
        ("AI Strategy for Executives: Organizational Adoption and Execution", PROFESSIONAL),
        ("Anxiety at Work (for People Leaders)", PROFESSIONAL),
        ("Fundamentals of Project Management", PROFESSIONAL),
        ("Access MBA- Bogota, Columbia", PROFESSIONAL),
        ("Bloomington, IN Roadshow- A free, Five Day Only Buying Event", PROFESSIONAL),
        ("Autism Echo & Developmental Disabilites.", PROFESSIONAL),
        ("Road to Retirement: Fundamentals of Retirement Income Planning", PROFESSIONAL),
    ],
)
def test_not_attendable_titles(title, reason):
    assert not_attendable_reason(title=title) == reason


@pytest.mark.parametrize(
    "title",
    [
        "Jazz Night at the Park",
        "Virtual Reality Arcade Night",
        "Spring Break Bash at The Bluebird",
        "Finals Week Pancake Breakfast",
        "Fitness Boot Camp in the Park",
        "Sunset Hike to the Summit",
        "Silent Auction: Bids Close at 8pm",
        "Farmers Market",
        "Comic Con Bloomington",
        "City Council Meeting",
        "Registration Required: Pottery for Beginners",
        "IU Real Estate Club Callout Meeting",
        "Bullwinkles Presents REUNION 2026",
        "YDSA 101!",
        "7th Annual Grassroots Music Seminar and Concert Series Tour",
        "A Master Class with Rahsaan Barber",
        "Senior Night: IU Volleyball vs Purdue",
        "Kappa Sigma Rush Week - Volleyball",
        "Board Game Engage Friday Meetup",
        "Women in Business - Callout Meeting",
        "Hela's Hollow Paranormal Expo",
        "Foraged, Found and Reimagined: Selected Works by Trish Korte",
        "Home Away from Home: Student Life on Campus",
        "Rock/Pop Night",
        "Club 3 and Me",
        "Waltz 101 (Q-Project)",
        "Book Club Social",
        "Echo & the Bunnymen Tribute Night",
        "Corporeality: Living in Our Bodies | Kinsey Institute",
        "Study Abroad Fair",
        "Wellness Week Yoga in the Park",
        "Shark Week Watch Party",
        "Top 40 Night at the Bluebird",
        # A class or workshop that is a fun thing to do in town stays.
        "Basics of Watercolor Workshop",
        "Pottery Class for Beginners",
        "Empanada Making Class",
        "Halloween Charcuterie Workshop at Soaked Winery",
        "Crimson Investment Group Call Out Meeting",
        "Small Business Saturday Pop Up Shop & Fashion Event",
        # Public and named lectures are talks people go to.
        "2026 Thomas H. Lake Lecture with Meghan Sullivan",
        "One Person, No Vote: A lecture and Q&A with Carol Anderson",
        "Lecture: Rivers",
        "General Board Meeting",
        "Free Lindy Hop Dance Lessons (Beginner)",
        "Weekly Latin Dance Lessons",
        "WellSpace Drop-In Series: Meet SWAC",
        "Bi-Weekly Application Accountability Night",
        "Superhero Movie Night",
        "Bible Study Group",
        "Study Abroad Fair: Meet the Advisors",
        "The Cancelled Plans Comedy Hour",
        "Halloween Treats & Tricks Magic Show",
        "DJ Night",
        "Supergroup: A Tribute to The Traveling Wilburys",
        "Musical Chairs Night",
        "Treasure Hunt Meeting Spot",
        "Art Lab Open Studio",
        "Family Weekend Tailgate",
        "Making Campus Accessible: Disability Advocacy Panel",
        "Alumni Networking Night for Seniors and Recent Grads",
        # Alumni groups and networking in town are open to young adults.
        "IU EXPAT Alumni Network",
        "IU Innovates Alumni Lunch: Food for Thought",
        "Kelley Dallas–Fort Worth: Coffee & Connections",
        "Finance and Business Networking | Elevating Your Potential",
        "Tech Networking Happy Hour",
        "Self Defense: Intro Class for Women",
        "Thank You Cards for Instructors and Staff",
        "Pilates Study Break at Wilson Library",
        "Kendo at UMD: Practice",
        "Movie Night for Adults",
        "No Shave November Kickoff",
        "Staff Picks Book Club",
        "Children’s Hospital Benefit Concert",
        "Teaching and Learning in Jazz: A Listening Party",
        "Zumba",
        "Gentle Yoga",
        "Study Abroad 101",
        "Pokemon Club",
        "Bloomington Board Game Club",
        "Senior Recital: Jane Doe, cello",
        "Family Weekend Concert",
        "Running Group",
        "Silent Auction: Bids Close at 8pm",
        "Community Thanksgiving Lunch",
        "Special Olympics Bowling",
        "Special Hours of Comedy at The Comedy Attic",
        "Social Work Interns Panel: Careers in Practice",
        "Trivia Night at Study Hall",
        "Family Time Travel Trivia Night",
        "Movement and Music Festival",
        "Early Registration Party at The Bluebird",
        "Homework Helpers Improv Show",
        "Drop-in Support Group for Grief",
        "Ally Week Kickoff",
        "Little Shop of Horrors",
        "Senior Recital: Lyrique Jones, horn",
        "Small Talk Practice for International Students",
        "Self-Defense Workshop",
        "Team Leader Social",
        "Chess Club",
        "Grade A Comedy Night",
        "Read to Me: Poetry Night",
        "Math Club Pi Day Party",
        "Exec Board Social",
        "Chi Alpha Large Group Service",
        "Read to Me: A Night of Poetry",
        "Memory Lane Karaoke",
        "Youth Orchestra Concert",
        "Open Mic Night",
        "Ear Acupuncture Together: A Moment of Calm",
        "Little Beats Dance Party at The Bluebird",
        "Open Call Comedy Night",
        "Bell Tower Concert",
        "Santa Speedo Run",
        "Community Toy Swap",
        "Tutoring Volunteer Social",
        "Tech Support Group Improv Show",
        "Alumni in Tech Panel",
        "Full Moon Fever: Tom Petty Tribute",
        "Baby Gym Rats: Comedy Night",
        "Read on the Rugby Field: Poetry Picnic",
        "Advisors and Students Mixer",
        "Tech Time Travel Film Night",
        "Pick-Up Basketball",
        "Faculty vs Students Brunch Trivia",
        "Elementary Particles at the Planetarium",
        "Writing Assistance Volunteers Social",
        "Order by Number: A Comedy Show",
        "Program Full of Surprises: Holiday Revue",
        "Talk About Your Dissertation Over Coffee",
        "Participant Training Day Concert",
        "Thriving After College: Alumni Panel",
        # An open panel ("Audience: Everyone") at Drexel: kept.
        "Research Funding Strategies in the Face of Adversity",
        "Hora del Cafe",
        "Senior Salute and hot chocolate bar",
        "The Dramatics Society Presents: God of Carnage",
        "Open Rehearsal: Symphony Orchestra",
        "Fashion Designer Runway Show",
        "Graduate School Application Workshop",
        "Brown Club of Rhode Island Holiday Party",
        "Memory and the Brain: A Lecture",
        "Sensation: A Dance Showcase",
        "School of Rock Tribute Night",
        "Discover the Night Sky: Stargazing",
        "Small Group Chat with the Poet Laureate",
        "Sensory Friendly Sunday",
        "Building Relationships: A Healthy Dating Workshop",
        "Out of Service: An Elevator Pitch Comedy Night",
        "Communications Committee Open Mic",
        "Club Fair Information Table",
        "Fine Motorcycles of the 1960s: A Film Night",
        "Pub Crawl for Sensory Science Club",
        "Rave Reviews: Student Film Showcase",
        "Veterans Day Concert",
        "Spotlight on Faculty Composers: A Recital",
        # A UMN student org event where faculty speak to students: kept.
        "Faculty Spotlight Lunch and Learn",
        "Pizza for Postdocs and Grad Students Mixer",
        "Campus Mailroom Holiday Card Drive",
        "Open Mic for International Students",
        "Key Club Records Listening Party",
        "Creative Writing Workshop: Aging Gracefully in Fiction",
        "Theater for Youth Empowerment: A Panel",
        "Legal Clinic Comedy Hour",
        "Workshop for Job Seekers and Students",
        "Senior Community Day of Service Kickoff",
        "Former Girl Scouts Panel: Meeting the Moment",
        "Youth Edition Hip Hop Showcase Afterparty",
        "Self-Care Talk and Tea",
        "RCR Robotics Club Showcase",
        # Research training graduate students take, and student-facing career and
        # money events (ChatGPT review of #175).
        "RCR: The Publication Process: An Editor’s View",
        "RCR: Evaluating Generative AI for your Research Workflow",
        "Job Seekers: Internship Fair for Students",
        "Job Seekers: Networking Night for Recent Graduates",
        "Money Smart: Budgeting Basics for College Students",
        "Money Smart Monday: Paying Off Student Loans",
        "Little Gymnasium Open Skate",
        "Submission Grappling Open Mat",
        "Jazz Seminar featuring the Faculty Combo",
        "Canvas Painting Night",
        "Staff Picks Movie Night",
        "Youth Clinic Volunteers Holiday Party",
        "Money Smart Week Trivia Night",
        "Rotary Club Pancake Breakfast Fundraiser",
        "Senior Studio Art Exhibition",
        "English Language Learners Club Potluck",
        "How We Age: The Science of Longevity",
        # A student org's watch-together event at UW: kept.
        'Attend "How Food Shapes Brain Health As We Age" Together',
        "What Is Cancel Culture?",
        "Adult LEGO® Club",
        "Reading Period Study Break",
        "Junior Recital – Willow Stracuzzi, cello",
        "Tour – Sea Turtle Hospital",
        "Food Pantry Volunteer Night",
        "Clothing Closet Fashion Show",
        "Santa's Letters: A Holiday Comedy",
        "Rescheduling Your Life: A Workshop",
        "Drop-In Tutorial: Mini Archiving Lab",
        "Thanksgiving Break Potluck",
        "Read Aloud Storytelling",
        "Spring 2027 Involvement Fair",
        "Closing Reception: Senior Thesis Show",
        "Doors Closed Festival",
        "Town Council Meeting",
        "Building Community Through Art",
        "O’Neill International Study Abroad Fair",
        "Coffee and Conversation: Meet the Kelley Women’s Council",
        "Instructors Showcase: Dance Faculty Concert",
        "Home Defense - Hockey Night at the Rink",
        "SWE Defense Industry Panel",
        "Put Your Course Curriculum to Work: Career Fair Prep",
        "Neurodiverse Students Social Hour",
        "Open Volleyball Ages 18-25",
        "Bethlehem Speed Dating Ages 18-24",
        "Leadership Series: Finding Your Voice",
        "Halloween Trivia Night",
        "Three Minute Thesis Prep Event (October)",
        "Senior Recital – Jane Doe, violin",
        "Teaching Kids to Code: A Volunteer Fair",
        "General Body Meeting",
        "Board of Programmers Meeting",
        "Study Abroad Fair",
        "The World is Your Classroom!",
        "Building a Successful MCAT Study Plan",
        "IU Football Watch Party: Hoosiers vs. Ohio State",
        "Janette Fishell, organ; remarks by Jesse Eschbach (University of North Texas, Emeritus)",
    ],
)
def test_attendable_titles_are_kept(title):
    assert not_attendable_reason(title=title) is None


def test_description_naming_a_symposium():
    reason = not_attendable_reason(
        title="Beyond the Bench: Honoring Dr. Gary Landreth’s Contributions to Science",
        description="This symposium will bring together alumni, trainees, colleagues and "
        "researchers who will share stories.",
    )
    assert reason == CONFERENCE


def test_platform_as_venue_is_virtual():
    assert not_attendable_reason(title="Book Talk", venue="Online") == VIRTUAL
    assert not_attendable_reason(title="Book Talk", venue="Zoom") == VIRTUAL
    # A real place merely named after something else is kept.
    assert not_attendable_reason(title="Book Talk", venue="Monroe County Library") is None


def test_description_only_counts_when_explicit():
    explicit = "This is a virtual event. A Zoom link will be sent after registration."
    assert not_attendable_reason(title="Book Talk", description=explicit) == VIRTUAL
    in_passing = "Buy tickets online. Parking in the conference center garage."
    assert not_attendable_reason(title="Book Talk", description=in_passing) is None
    closed = "This session is for IU faculty and staff only."
    assert not_attendable_reason(title="Benefits Q&A", description=closed) == INTERNAL
    assert not_attendable_reason(title="Gala", description="By invitation only.") == INTERNAL


def test_schema_org_attendance_mode():
    online = {"eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode"}
    hybrid = {"eventAttendanceMode": "https://schema.org/MixedEventAttendanceMode"}
    assert not_attendable_reason(title="Talk", raw=online) == VIRTUAL
    assert not_attendable_reason(title="Talk", raw=hybrid) is None


def test_source_category_label():
    assert not_attendable_reason(title="Spring", source_category="Academic Calendar") == DEADLINE
    assert not_attendable_reason(title="Talk", source_category="Online") == VIRTUAL
    assert not_attendable_reason(title="Talk", source_category="Music") is None


# --- the import -------------------------------------------------------------

JSONLD_CONFIG = SiteConfiguration(pattern_name="json_ld_event", listing_url="https://example.com/events")


def _jsonld_page(*events: dict) -> str:
    blocks = "".join(
        f'<script type="application/ld+json">{json.dumps(e)}</script>' for e in events
    )
    return f"<html><head><title>Events</title>{blocks}</head><body></body></html>"


def _event(name: str, slug: str, **extra) -> dict:
    return {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": name,
        "startDate": "2030-06-01T19:00:00-05:00",
        "url": f"https://example.com/events/{slug}",
        "location": {"@type": "Place", "name": "Central Park Bandshell"},
        **extra,
    }


def _page_handler(body: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    return handler


@pytest.fixture
async def approved_website(db_session, make_city, make_website, make_user):
    website = make_website(make_city(), name="Src", base_url="https://example.com")
    admin = make_user(email="approver@example.com")
    website.configuration = JSONLD_CONFIG.model_dump(mode="json")
    db_session.commit()
    with patched_http_fetch(html_handler("jsonld_single_event.html")):
        await preview_extraction(db_session, website)
    approve_configuration(db_session, website, approved_by_user_id=admin.id)
    return website


@pytest.mark.asyncio
async def test_import_leaves_out_unattendable_events(db_session, approved_website):
    page = _jsonld_page(
        _event("Jazz Night", "jazz"),
        _event("PMP Certification Bootcamp", "pmp"),
        _event("Book Talk", "talk",
               eventAttendanceMode="https://schema.org/OnlineEventAttendanceMode"),
    )
    with patched_http_fetch(_page_handler(page)):
        result = await run_extraction(db_session, approved_website, triggered_by_user_id=None)

    assert [e.title for e in db_session.query(Event)] == ["Jazz Night"]
    assert result.status == "success"  # a filtered listing is not a broken one
    run = db_session.get(ExtractionRun, result.run_id)
    assert "not_attendable_excluded:2" in run.warnings


@pytest.mark.asyncio
async def test_import_takes_down_an_event_imported_before_the_filter(
    db_session, approved_website, monkeypatch
):
    page = _jsonld_page(_event("Jazz Night", "jazz"), _event("Add/Drop Deadline", "drop"))
    monkeypatch.setattr(get_settings(), "attendability_filter_enabled", False)
    with patched_http_fetch(_page_handler(page)):
        await run_extraction(db_session, approved_website, triggered_by_user_id=None)
    assert db_session.query(Event).filter_by(is_active=True).count() == 2

    monkeypatch.setattr(get_settings(), "attendability_filter_enabled", True)
    with patched_http_fetch(_page_handler(page)):
        await run_extraction(db_session, approved_website, triggered_by_user_id=None)
    db_session.expire_all()
    active = [e.title for e in db_session.query(Event).filter_by(is_active=True)]
    assert active == ["Jazz Night"]


def test_cleanup_dry_run_changes_nothing_then_apply_deactivates(
    db_session, make_city, make_event
):
    city = make_city()
    make_event(city, title="Jazz Night", canonical_url="https://x/1")
    make_event(city, title="Virtual Info Session", canonical_url="https://x/2")

    found = hide_unattendable_events(db_session, apply=False)
    assert [(e.title, r) for e, r in found] == [("Virtual Info Session", VIRTUAL)]
    assert db_session.query(Event).filter_by(is_active=True).count() == 2

    hide_unattendable_events(db_session, apply=True)
    db_session.expire_all()
    assert [e.title for e in db_session.query(Event).filter_by(is_active=True)] == ["Jazz Night"]


def test_cleanup_decodes_html_entities_left_in_stored_titles(db_session, make_city, make_event):
    city = make_city()
    make_event(city, title="Rock &amp;amp; Roll", venue="Bear&#8217;s Place",
               canonical_url="https://x/1")
    make_event(city, title="Jazz & Blues", canonical_url="https://x/2")

    assert [e.title for e in decode_stored_html_entities(db_session, apply=False)] == [
        "Rock &amp;amp; Roll"
    ]
    decode_stored_html_entities(db_session, apply=True)
    db_session.expire_all()
    event = db_session.query(Event).filter_by(canonical_url="https://x/1").one()
    assert (event.title, event.venue, event.normalized_title) == (
        "Rock & Roll", "Bear’s Place", title_key("Rock & Roll")
    )


@pytest.mark.asyncio
async def test_scheduler_sweep_takes_down_unattendable_events(db_session, make_city, make_event):
    from app.scheduler.runtime import SchedulerRuntime

    city = make_city(name="Bloomington", slug="bloomington", state_or_region="Indiana")
    make_event(city, title="Jazz Night", canonical_url="https://x/1")
    make_event(city, title="Monday Lecture", canonical_url="https://x/2")

    runtime = SchedulerRuntime(holder="test")
    await runtime._attendability_sweep_tick()  # not the leader: leaves everything
    db_session.expire_all()
    assert db_session.query(Event).filter_by(is_active=True).count() == 2

    runtime._is_leader = True
    await runtime._attendability_sweep_tick()
    db_session.expire_all()
    assert [e.title for e in db_session.query(Event).filter_by(is_active=True)] == ["Jazz Night"]



@pytest.mark.parametrize(
    "url,internal",
    [
        ("https://events.iu.edu/campus-center/event/2454799-cell-biology", True),
        ("https://events.iu.edu/iuhumanrescal/event/2333565-lean-and-ai-20", True),
        ("https://events.iu.edu/hsb/event/2396885-simucase-group-4", True),
        ("https://events.iu.edu/kelley-staff/event/2410614-faculty-staff-block-party", True),
        ("https://events.iu.edu/facet/event/2394003-3-for-30-genai-series", True),
        ("https://events.iu.edu/live/event/123-jazz-night", False),
        ("https://example.com/campus-center/event/1", False),
        (None, False),
    ],
)
def test_room_booking_calendar(url, internal):
    reason = not_attendable_reason(title="Jazz Night", url=url)
    assert (reason == INTERNAL) is internal


@pytest.mark.parametrize(
    "url,alumni",
    [
        ("https://events.iu.edu/iu-alumni/event/2355473-raclin-legends-honors-night", True),
        ("https://events.iu.edu/emeriti/event/2314693-poetry-writing-group", True),
        ("https://events.iu.edu/northeast-alumni/event/2381012-nei-region-silver-screens", True),
        ("https://events.iu.edu/live/event/123-jazz-night", False),
    ],
)
def test_alumni_calendar(url, alumni):
    reason = not_attendable_reason(title="Jazz Night", url=url)
    assert (reason == AUDIENCE) is alumni


def test_named_lecture_on_alumni_calendar_is_kept():
    url = "https://events.iu.edu/iu-alumni/event/2408095-michael-r-cohen-lectureship"
    assert not_attendable_reason(title="Michael R. Cohen Lectureship", url=url) is None


def test_executive_education_calendar():
    url = "https://events.iu.edu/kelley-execed/event/2137062-leading-with-ai"
    assert not_attendable_reason(title="Leading with AI: Influence", url=url) == PROFESSIONAL


# Academic programming and a department's working groups are left out; things
# a student or resident can go and take part in stay, whoever hosts them.
@pytest.mark.parametrize(
    "title,reason",
    [
        ('Physics Colloquium: "Teaching Students How to Learn in an AI World"', CONFERENCE),
        ('Department of Chemistry Graduate Student Seminar Series: "Mechanistic Studies"',
         CONFERENCE),
        ("MMGE CME Seminar Series - Student Presentations", CONFERENCE),
        ("AI Research Brown Bag Talk - Prof. Jiang Bian", CONFERENCE),
        ("EEB Brown Bag: Melissa Wannemacher", CONFERENCE),
        ("Guest Lecture: AI Ethics", CONFERENCE),
        ("Guest Speaker: Jane Doe on Climate", CONFERENCE),
        ("Monday Night Lecture Series: The History of Jazz", CONFERENCE),
        ("Kristýna Milde | Forest as Home: Landscape, Memory, Connection | Lecture", CONFERENCE),
        ("Undergraduate Research Symposium", CONFERENCE),
        ("Research Presentation: Undergraduate Posters", CONFERENCE),
        ("Emily DeTemple, O'Neill Environmental Science Ph.D. Candidate, Exit Seminar",
         CONFERENCE),
        ("Sociolinguistics Discussion Group", INTERNAL),
        ("Syntax-Semantics Reading Group", INTERNAL),
        ("Neuroscience Journal Club", INTERNAL),
        ("Elston Lab Group", INTERNAL),
        ("Weekly Research Group Check-in", INTERNAL),
        ("Works-in-Progress Seminar: Early Modern Studies", INTERNAL),
        ("Dissertation Writing Group", INTERNAL),
    ],
)
def test_academic_programming_is_left_out(title, reason):
    assert not_attendable_reason(title=title) == reason


@pytest.mark.parametrize(
    "title",
    [
        "Gallery Talk: Impressionism in the Permanent Collection",
        "Artist Talk with Maya Lin",
        "Lecture-Recital: Bach Cello Suites",
        "Brown Bag Book Club",
        "Book Club: The Women",
        "Letterpress Open Lab",
        "Riso Lab",
        "Sewing Lab",
        "Research Lab Open House",
        "Watercolor Workshop",
        "Open Studio",
        "Free Friday Bouldering",
        "Magic The Gathering Club Meeting",
        "Mental Health Support Group",
        "Film Screening and Discussion",
    ],
)
def test_activities_people_take_part_in_are_kept(title):
    assert not_attendable_reason(title=title) is None


# The four All-Ages Day listings seen in production: the library's Teen Space
# is the room, and the title says the day is for everyone.
@pytest.mark.parametrize(
    "title",
    [
        "All-Ages Day at the Southwest Teen Space",
        "All-Ages Day at the Ellettsville Teen Space",
        "All-Ages Day at the Downtown Teen Space",
        "All Ages Day at the Southwest Teen Space",
    ],
)
def test_all_ages_day_at_a_teen_space_is_kept(title):
    assert not_attendable_reason(title=title) is None


@pytest.mark.parametrize(
    "title",
    [
        # Teen-only programs are still left out.
        "Introduction to Wheelthrowing for Teens with Nasia Palaios",
        "FFY Teen Halloween Night",
        "Fall 2026 Teen Takeover",
        "Teen Space Open Hours",
        # A title that says "all ages" but still sets an age limit.
        "All Ages Welcome: Teen Night, Ages 13-18",
        "All-Ages Teen Art Club (Teens Only)",
        "All Ages Story Time for Kids Under 5",
        "All-Ages Senior Social 55+",
    ],
)
def test_teen_only_and_contradictory_titles_stay_out(title):
    assert not_attendable_reason(title=title) == AUDIENCE


def test_only_the_title_can_open_an_event_to_all_ages():
    # A venue or description saying "all ages" doesn't override the title.
    assert (
        not_attendable_reason(
            title="Teen Craft Night",
            venue="All Ages Room, Downtown Library",
            description="All ages welcome.",
        )
        == AUDIENCE
    )


_COURSE_PREP = (
    "Each session begins with a guided walkthrough, followed by open work time to work on "
    "your own course. This session is your last opportunity to place an order before "
    "materials are delivered to Canvas and students are billed."
)


@pytest.mark.parametrize(
    "venue",
    ["Virtual/Online Events", "Virtual/Online Workshop", "Online / Virtual", "Virtual Event",
     "(Online)"],
)
def test_online_only_venue_is_left_out(venue):
    title = "Friends of Bronx River Forest Meeting"
    assert not_attendable_reason(title=title, venue=venue) == VIRTUAL


@pytest.mark.parametrize("venue", ["Virtual/Online Events Room 2", "Online Learning Center"])
def test_rooms_named_for_online_things_are_kept(venue):
    assert not_attendable_reason(title="Friends of Bronx River Forest Meeting", venue=venue) is None


@pytest.mark.parametrize(
    "venue",
    ["Children's Program Room", "Children’s Activity Room", "Youth Program Room",
     "Owen County Public Library · Youth Services Area, 10 S Montgomery St"],
)
def test_childrens_room_venue_is_for_kids(venue):
    assert not_attendable_reason(title="Train Tuesday", venue=venue) == AUDIENCE


@pytest.mark.parametrize(
    "venue", ["Children's Museum Lobby", "Teen Area", "Program Room", "Youth Hostel Common Room"]
)
def test_other_rooms_are_kept(venue):
    assert not_attendable_reason(title="Train Tuesday", venue=venue) is None


@pytest.mark.parametrize(
    ("title", "venue"),
    [
        ("Board Games for All Ages", "Youth Program Room"),
        ("All-Ages Holiday Sing-Along", "Children's Program Room"),
        ("Adult Coloring Night", "Children’s Activity Room"),
        ("Craft Night for Grown-Ups", "Ives Children's Program Room, Ives Main Library"),
        ("Trivia Night (18+)", "Owen County Public Library · Youth Services Area"),
    ],
)
def test_childrens_room_with_all_ages_or_adult_title_is_kept(title, venue):
    # An explicit all-ages or adult title outranks the room name (ChatGPT review of #176).
    assert not_attendable_reason(title=title, venue=venue) is None


def test_childrens_room_with_age_limited_all_ages_title_is_still_for_kids():
    title = "All Ages Storytime (ages 2-5)"
    assert not_attendable_reason(title=title, venue="Youth Program Room") == AUDIENCE


@pytest.mark.parametrize("venue", ["Online - Zoom", "Virtual - Teams", "Zoom - Online",
                                   "Online via Zoom", "Virtual (Zoom)", "Online / Webex"])
def test_platform_only_venue_for_instructors_is_left_out(venue):
    assert (
        not_attendable_reason(
            title="Course Prep with IU eTexts: Last Call for Spring Orders",
            description=_COURSE_PREP,
            venue=venue,
        )
        == VIRTUAL
    )


@pytest.mark.parametrize(
    ("title", "description"),
    [
        # A public talk and an online club meeting name no instructor audience.
        ("Climate Science Public Talk", "Join researchers for a talk open to everyone."),
        ("Chess Club Weekly Meetup", "All students welcome, beginners too."),
    ],
)
def test_platform_only_venue_without_an_instructor_audience_is_kept(title, description):
    assert not_attendable_reason(title=title, description=description, venue="Online - Zoom") \
        is None


@pytest.mark.parametrize("venue", ["300 N Eagleson & Online", "NS 245 and Online",
                                   "Wells Library - Zoom Room", "Online Learning Center"])
def test_a_venue_naming_a_place_is_not_platform_only(venue):
    assert not_attendable_reason(
        title="From Chaos to Cohesion with Course Maps",
        description="Course maps can help you see how your courses fit together.",
        venue=venue,
    ) is None


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Keiretsu Forum South-East & Texas - December Meeting", PROFESSIONAL),
        (
            "Nebraska Nonprofit Management Institute - Understanding Nonprofit Financial "
            "Statements",
            PROFESSIONAL,
        ),
        ("Focused and Comprehensive ABA Models", PROFESSIONAL),
        ("Pesticide Safety For Homeowners", AUDIENCE),
        ("Last Day of School Party", AUDIENCE),
        ("Wellness Walk: Office of Student Life Engagement Committee", INTERNAL),
        ("Future-Ready Careers: Discover Graduate Programs in AI, Applied Data Science", INTERNAL),
        ("PreMed PreHealth: Ask the Admissions Director", INTERNAL),
        ("Norris Mini Courses Regular Registration", DEADLINE),
        ("Holiday Stress Buster Massage Specials", DEADLINE),
        ("Home for the Holidays Limited-Time Membership Special", DEADLINE),
        ("Call to Artists: Afrofuturism Week Exhibition", DEADLINE),
    ],
)
def test_dec16_titles_are_left_out(title, reason):
    assert not_attendable_reason(title=title) == reason


@pytest.mark.parametrize(
    "title",
    [
        "Student Forum on Housing",
        "Nonprofit Career Fair",
        "ABBA Tribute Night",
        "Off-Campus Housing 101: Renting Your First Apartment",
        "End of Semester Party",
        "Student Engagement Fair",
        "Graduate Student Social",
        "Mini Courses: Intro to Pottery",
        "The ConstelLate Show: Holiday Special",
        "Calling All Artists: Open Studio Night",
        "Call to Action Rally",
        # Review of #180: homeowner workshops that also name renters or students, and
        # the exhibitions a call to artists leads to.
        "Housing Rights for Homeowners and Renters",
        "Financial Aid for Homeowners and Students",
        "Tenant and Renter Workshop: Tips for Homeowners and Tenants",
        "Call to Artists Exhibition: Opening Reception",
        "Call to Artists Showcase",
        "Call to Artists: Afrofuturism Week Exhibition on View",
    ],
)
def test_dec16_lookalikes_are_kept(title):
    assert not_attendable_reason(title=title) is None


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Dance Party for Littles", AUDIENCE),
        ("Story Surprise! - Kid Edition", AUDIENCE),
        ("Story Time: Kids Edition", AUDIENCE),
        ("Crucial Conversations Training", PROFESSIONAL),
        ("Crucial Conversations\u00ae Workshop", PROFESSIONAL),
        ("SME Professional Chapter 275 Kickoff", PROFESSIONAL),
        ("Dottie Stop: Hy-Vee", INTERNAL),
        ("Nativity Fast Ends", DEADLINE),
        ("Lenten Fast Begins", DEADLINE),
    ],
)
def test_dec17_titles_are_left_out(title, reason):
    assert not_attendable_reason(title=title) == reason


@pytest.mark.parametrize(
    "title",
    [
        "Alpha Kappa Psi Professional Chapter Meeting",
        "Pancake Breakfast Ends Finals Week",
        "Free Breakfast",
        "Breaking the Fast: Iftar Dinner",
        "Fast Food Trivia Night",
        "Little Shop of Horrors",
        "Littles and Bigs Reveal Night",
        "Directors Edition Screening",
        "Dottie's Diner Open Mic",
        "Difficult Conversations About Climate: Student Panel",
        # Review of #183: other events with these words stay.
        "Crucial Conversations: Community Town Hall",
        "Family Festival: Kid Edition",
        "Trivia Night: Kid Edition",
    ],
)
def test_dec17_lookalikes_are_kept(title):
    assert not_attendable_reason(title=title) is None


@pytest.mark.parametrize(
    "title",
    ["Kwanzaa Begins", "Kwanzaa Ends", "Eid al-Fitr Ends", "Black History Month Begins",
     "Women\u2019s History Month Begins", "Ramadan Begins"],
)
def test_dec19_observance_markers_are_left_out(title):
    assert not_attendable_reason(title=title) == DEADLINE


@pytest.mark.parametrize(
    "title",
    ["Kwanzaa Celebration", "Black History Month Begins: Opening Reception",
     "Eid al-Fitr Dinner", "Spring Break Begins Party", "Women's History Month Film Series"],
)
def test_dec19_observance_lookalikes_are_kept(title):
    assert not_attendable_reason(title=title) is None


def test_a_post_the_calendar_says_is_not_an_event_is_left_out():
    assert not_attendable_reason(
        title="WHAT IS THOMISTIC INSTITUTE", venue="INFORMATIONAL POST (NOT AN EVENT)"
    ) == DEADLINE
    assert not_attendable_reason(title="Open Mic", venue="Not Another Bar") is None


@pytest.mark.parametrize(
    "venue",
    ["Webinar (Online)", "Zoom | Register for link", "All Day Online",
     "1:00 PM - 2:00 PM Online"],
)
def test_dec16_online_venues_are_left_out(venue):
    assert not_attendable_reason(title="Mindful Mondays", venue=venue) == VIRTUAL


@pytest.mark.parametrize(
    "venue",
    ["2501 Wang Hall Via Zoom", "All Day Online Learning Center", "Zoom | Kirk Hall 101"],
)
def test_dec16_online_lookalike_venues_are_kept(venue):
    assert not_attendable_reason(title="Mindful Mondays", venue=venue) is None


@pytest.mark.parametrize(
    "title", ["Anime Jeopardy!", "Pokémon Scavenger Hunt", "Decorate and Gift a Mug"]
)
def test_teen_and_general_programs_in_a_childrens_room_are_kept(title):
    assert not_attendable_reason(title=title, venue="Children's Program Room") is None


def test_other_childrens_room_programs_are_still_for_kids():
    assert not_attendable_reason(title="Music & Fun!", venue="Children's Program Room") == AUDIENCE


@pytest.mark.parametrize(
    "title",
    ["Museum of Natural History and Planetarium Closed", "Last day of Ridv\u00e1n",
     "First day of Ridvan", "First Day of Ramadan", "First day of Great Lent"],
)
def test_dec22_closures_and_observance_days_are_left_out(title):
    assert not_attendable_reason(title=title) == DEADLINE


@pytest.mark.parametrize(
    "title",
    ["AKPsi Closed Night - Spring 2027", "The Doors Closed: A Play",
     "First Day of Ramadan Iftar Dinner", "Last Day of Advent Concert",
     "First Day of Class Celebration", "Ridv\u00e1n Celebration"],
)
def test_dec22_lookalikes_are_kept(title):
    assert not_attendable_reason(title=title) is None


@pytest.mark.parametrize(
    "title",
    ["Lap Swim", "Open Rec Volleyball", "Open Rec Basketball", "Open Rec Badminton",
     "Open Rec Climbing", "Open Rec Bouldering", "Open Rec Field Use", "Open Rec Swim",
     "Open Rec Pickleball", "Open Rec Soccer", "Open Rec Futsal", "Open Rec Table Tennis",
     "Open Rec Racquetball", "Open Rec Squash", "Open Recreation Pickleball",
     "  open rec volleyball  "],
)
def test_rec_center_open_hours_are_left_out(title):
    # ahna, 2026-12-29: hide UC Berkeley's rec center hours.
    assert not_attendable_reason(title=title) == DEADLINE


@pytest.mark.parametrize(
    "title",
    ["Lap Swim Fundraiser for Cal Aquatics", "Open Rec Volleyball Tournament",
     "Glow Night: Open Rec Basketball and DJ", "Learn to Climb: Bouldering Basics",
     "California Women's Basketball vs Stanford"],
)
def test_rec_center_lookalikes_are_kept(title):
    assert not_attendable_reason(title=title) is None
